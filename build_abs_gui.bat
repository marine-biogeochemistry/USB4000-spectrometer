@echo off
REM ===================================================================
REM  build_abs_gui.bat - build USB4000_Abs.exe from USB4000_abs_gui.py
REM
REM  Double-click it, or run it from any prompt. It does NOT need
REM  administrator rights and it does NOT need conda to be activated -
REM  it finds the environment's python.exe itself.
REM
REM  Builds ONE self-contained .exe by default: everything is packed
REM  inside it, so the file can be copied anywhere on its own. The cost is
REM  start-up time - it unpacks itself to a temporary folder each launch.
REM
REM  Options (in any order):
REM      onedir     a folder instead of one file - starts much faster, but
REM                 the exe only runs from inside that folder
REM      console    keep a console window so tracebacks are visible
REM      C:\path\to\python.exe    use this interpreter
REM
REM  Output: dist\USB4000_Abs.exe, plus dist\drivers\ ready to install
REM ===================================================================
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo.
echo  USB4000 absorbance GUI - build
echo  ------------------------------
echo  Folder: %CD%
echo.

REM An elevated session does not inherit mapped network drives, so a
REM script on H: can end up unable to see its own folder.
if not exist "USB4000_abs_gui.py" (
  echo  [ERROR] USB4000_abs_gui.py is not in the folder above.
  echo.
  echo  If this file lives on a mapped network drive and you started it
  echo  with "Run as administrator", the elevated session cannot see that
  echo  drive. Copy the whole folder somewhere local, e.g. C:\temp, and
  echo  run it from there. This script does not need admin anyway.
  goto fail
)

set NAME=USB4000_Abs
set MODE=--onefile
set WINDOW=--windowed
set PYEXE=

:parse
if "%~1"=="" goto findpython
if /i "%~1"=="onefile" set MODE=--onefile
if /i "%~1"=="onedir" set MODE=--onedir
if /i "%~1"=="console" set WINDOW=--console
echo %~1 | findstr /i /e "python.exe" >nul && set PYEXE=%~1
shift
goto parse

:findpython
REM Try, in order: one given on the command line, the active environment,
REM then the usual places marine_env lives.
if not "%PYEXE%"=="" goto gotpython
if not "%CONDA_PREFIX%"=="" if exist "%CONDA_PREFIX%\python.exe" (
  set PYEXE=%CONDA_PREFIX%\python.exe
  goto gotpython
)
for %%P in (
  "C:\anaconda\envs\marine_env\python.exe"
  "%USERPROFILE%\anaconda3\envs\marine_env\python.exe"
  "%LOCALAPPDATA%\anaconda3\envs\marine_env\python.exe"
  "C:\ProgramData\anaconda3\envs\marine_env\python.exe"
) do (
  if exist %%P (
    set PYEXE=%%~P
    goto gotpython
  )
)

echo  [ERROR] Could not find the marine_env python.exe.
echo.
echo  Either activate the environment first:
echo      conda activate marine_env
echo      build_abs_gui.bat
echo  or pass the interpreter directly:
echo      build_abs_gui.bat C:\path\to\envs\marine_env\python.exe
echo.
echo  "conda env list" shows where your environments are.
goto fail

:gotpython
echo  Python : %PYEXE%
"%PYEXE%" -c "import sys; print('  Version:', sys.version.split()[0])"
if errorlevel 1 (
  echo  [ERROR] That interpreter did not run.
  goto fail
)

"%PYEXE%" -c "import PyInstaller" 2>nul
if errorlevel 1 (
  echo.
  echo  [ERROR] PyInstaller is not installed in that environment.
  echo          Install it with:
  echo              "%PYEXE%" -m pip install pyinstaller
  goto fail
)

REM libusb-1.0.dll is loaded through ctypes at run time, so PyInstaller
REM cannot see it by itself. Without it the exe finds no spectrometer.
for %%I in ("%PYEXE%") do set PYDIR=%%~dpI
set LIBUSB=%PYDIR%Library\bin\libusb-1.0.dll
if not exist "%LIBUSB%" (
  echo.
  echo  [ERROR] libusb-1.0.dll not found at:
  echo          %LIBUSB%
  echo          Install it with:
  echo              conda install -c conda-forge libusb
  goto fail
)
echo  libusb : %LIBUSB%

REM "conda activate" puts these directories on PATH, and PyInstaller works
REM out a module's DLL dependencies by resolving them through PATH. Without
REM them, _ctypes.pyd's ffi.dll is never found and never bundled, and the
REM exe dies at startup with:
REM    ImportError: DLL load failed while importing _ctypes
REM This is why the build has to set them even though it finds python.exe
REM by path rather than asking you to activate the environment.
set PATH=%PYDIR%;%PYDIR%Library\bin;%PYDIR%Library\mingw-w64\bin;%PYDIR%Library\usr\bin;%PYDIR%Scripts;%PATH%

REM Belt and braces: name ffi.dll explicitly if it is there, so the one
REM dependency that breaks the build most loudly cannot be missed.
set FFI=
if exist "%PYDIR%Library\bin\ffi.dll" set FFI=--add-binary "%PYDIR%Library\bin\ffi.dll;."
if exist "%PYDIR%Library\bin\libffi-8.dll" set FFI=%FFI% --add-binary "%PYDIR%Library\bin\libffi-8.dll;."
REM "%FFI%" cannot be quote-tested: its own value contains quotes.
if defined FFI echo  libffi : found

echo.
echo  Building %NAME% (%MODE% %WINDOW%) - this takes a few minutes ...
echo.

"%PYEXE%" -m PyInstaller ^
  --noconfirm --clean %MODE% %WINDOW% ^
  --name "%NAME%" ^
  --icon "abs_icon.ico" ^
  --add-data "abs_icon.ico;." ^
  --add-data "USB4000_abs_help.txt;." ^
  --add-binary "%LIBUSB%;." %FFI% ^
  --collect-all seabreeze ^
  --collect-all usb ^
  --hidden-import seabreeze.pyseabreeze ^
  --hidden-import seabreeze.cseabreeze ^
  --hidden-import matplotlib.backends.backend_qtagg ^
  --exclude-module PyQt5 ^
  --exclude-module PyQt6 ^
  --exclude-module tkinter ^
  --exclude-module pyqtgraph ^
  "USB4000_abs_gui.py"

if errorlevel 1 (
  echo.
  echo  [ERROR] PyInstaller failed - the reason is in the output above.
  goto fail
)

REM ---- ship the USB driver beside the exe -------------------------------
REM The .inf files have to sit on disk for Device Manager or pnputil to
REM install them, so they are copied out rather than bundled inside.
if "%MODE%"=="--onefile" (set TARGET=dist) else (set TARGET=dist\%NAME%)

echo.
echo  Copying USB4000 driver files to %TARGET%\drivers ...
if not exist "%TARGET%\drivers" mkdir "%TARGET%\drivers"
if exist "USB4000" xcopy /E /I /Y /Q "USB4000" "%TARGET%\drivers\USB4000" >nul
if exist "seabreeze_drivers" xcopy /E /I /Y /Q "seabreeze_drivers" "%TARGET%\drivers\seabreeze_drivers" >nul
if exist "install_USB4000_driver.bat" copy /Y "install_USB4000_driver.bat" "%TARGET%\" >nul
REM A copy beside the exe can be edited; the program prefers it over the
REM one packed inside the build.
if exist "USB4000_abs_help.txt" copy /Y "USB4000_abs_help.txt" "%TARGET%\" >nul

echo.
echo  ==================================================================
echo   Done.
echo.
echo   Program : %CD%\%TARGET%\%NAME%.exe
echo   Drivers : %CD%\%TARGET%\drivers
echo.
if "%MODE%"=="--onedir" (
  echo   This is a FOLDER build: the exe only runs from inside
  echo   %CD%\%TARGET% - copy the whole folder, not just the .exe.
) else (
  echo   This is a single-file build: the .exe can be copied on its own,
  echo   though it takes the drivers folder with it if you want to
  echo   install the USB driver on another machine.
)
echo.
echo   NOTE: run the exe from dist\ - the copy under build\ is only
echo   scratch and will fail with "Failed to load Python DLL".
echo.
echo   On a machine that has never run this spectrometer, install the
echo   driver first: right-click install_USB4000_driver.bat and choose
echo   "Run as administrator".
echo  ==================================================================
echo.
pause
endlocal
exit /b 0

:fail
echo.
pause
endlocal
exit /b 1
