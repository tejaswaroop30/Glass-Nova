@echo off
setlocal EnableExtensions
title Glass Nova - Installer

set "APP_DIR=%~dp0"
cd /d "%APP_DIR%"

set "VENV_DIR=%APP_DIR%.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYW=%VENV_DIR%\Scripts\pythonw.exe"
set "REQ_FILE=%APP_DIR%requirements.txt"
set "LAUNCHER_BAT=%APP_DIR%Start_Glass_Nova.bat"

echo.
echo ============================================================
echo   Glass Nova - Guided Windows Setup
echo ============================================================
echo.

REM ------------------------------------------------------------
REM 1. Check whether Python is installed and version-compatible
REM ------------------------------------------------------------
echo [1/3] Checking Python installation...
set "PY_CMD="
set "PY_VER="
set "ANY_PY_VER="

call :find_compatible_python
if defined PY_CMD goto :python_ok

call :find_any_python
if defined ANY_PY_VER (
    echo.
    echo [ERROR] Incompatible Python version detected: %ANY_PY_VER%
    echo Glass Nova requires Python 3.10 to 3.14 ^(Python 3.11 or 3.12 is recommended^).
    echo.
    echo Please download and install Python 3.12 from the official website:
    echo   https://www.python.org/downloads/windows/
    echo.
    echo During setup, make sure to check: "Add python.exe to PATH"
    echo Then run Install_Nova.bat again.
    echo.
    pause
    exit /b 1
)

echo.
echo [ERROR] Python was not found on this PC.
echo Glass Nova requires Python 3.10 to 3.14 ^(Python 3.11 or 3.12 recommended^) to run.
where winget >nul 2>&1
if errorlevel 1 goto :manual_python_install

echo.
set "INSTALL_PY="
set /p "INSTALL_PY=Install official Python 3.12 automatically via Windows winget now? [Y/N]: "
if /i not "%INSTALL_PY%"=="Y" goto :manual_python_install

echo.
echo Installing Python 3.12 via winget...
winget install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements
if errorlevel 1 (
    echo.
    echo [ERROR] Automatic winget install did not complete. Falling back to manual instructions...
    goto :manual_python_install
)

echo.
echo Python 3.12 installed! Detecting Python...
set "PY_CMD="
set "PY_VER="
call :find_compatible_python
if not defined PY_CMD if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    set "PY_CMD="%LOCALAPPDATA%\Programs\Python\Python312\python.exe""
    set "PY_VER=3.12"
)
if defined PY_CMD goto :python_ok

echo Python 3.12 was installed. Please close this window and double-click Install_Nova.bat again so Windows refreshes PATH.
pause
exit /b 0

:manual_python_install
echo.
echo How to install Python:
echo   1. Download Python 3.12 from the official Python website:
echo      https://www.python.org/downloads/windows/
echo   2. Run the Python installer and CHECK the box:
echo      "Add python.exe to PATH"
echo   3. After Python finishes installing, double-click Install_Nova.bat again.
echo.
pause
exit /b 1

:python_ok
echo       Found compatible Python %PY_VER% ^(%PY_CMD%^).
echo.

REM ------------------------------------------------------------
REM 2. Create .venv virtual environment if it does not exist
REM ------------------------------------------------------------
if not exist "%REQ_FILE%" (
    echo [ERROR] requirements.txt was not found in:
    echo         "%APP_DIR%"
    echo Please make sure you extracted the entire Glass Nova ZIP folder and try again.
    echo.
    pause
    exit /b 1
)

if exist "%VENV_PY%" (
    echo [2/3] Existing .venv virtual environment found. Reusing it...
) else (
    echo [2/3] Creating virtual environment ^(.venv^)...
    call %PY_CMD% -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo.
        echo [ERROR] Failed to create the .venv virtual environment.
        echo Make sure you extracted the ZIP into a normal writable folder
        echo ^(such as Desktop or Documents^) and have enough disk space.
        echo.
        pause
        exit /b 1
    )
    echo       Virtual environment created successfully.
)
echo.

REM ------------------------------------------------------------
REM 3. Install dependencies from requirements.txt into .venv
REM ------------------------------------------------------------
echo [3/3] Installing Glass Nova dependencies from requirements.txt...
echo       ^(This may take 1 to 4 minutes on first setup. Please wait...^)
echo.
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install required Python packages.
    echo Possible causes:
    echo   - No active internet connection during installation.
    echo   - A temporary network or PyPI timeout.
    echo   - An incompatible Python version ^(Python 3.11 or 3.12 is recommended^).
    echo.
    echo Please check the error details above, then run Install_Nova.bat again.
    echo.
    pause
    exit /b 1
)

echo.
echo ============================================================
echo   Glass Nova installation completed successfully!
echo ============================================================
echo.

REM ------------------------------------------------------------
REM 4. Offer to launch Glass Nova immediately
REM ------------------------------------------------------------
set "LAUNCH_CHOICE="
set /p "LAUNCH_CHOICE=Would you like to launch Glass Nova now? (Y/N): "

if /i "%LAUNCH_CHOICE%"=="Y" goto :launch_nova
if /i "%LAUNCH_CHOICE%"=="YES" goto :launch_nova

echo.
echo You can launch Glass Nova anytime by double-clicking Start_Glass_Nova.bat.
echo.
pause
exit /b 0

:launch_nova
echo.
if exist "%LAUNCHER_BAT%" (
    echo Launching Glass Nova via Start_Glass_Nova.bat...
    call "%LAUNCHER_BAT%"
) else if exist "%VENV_PYW%" (
    echo Launching Glass Nova...
    start "" /D "%APP_DIR%" "%VENV_PYW%" "%APP_DIR%ui.py"
) else (
    echo Launching Glass Nova...
    start "" /D "%APP_DIR%" "%VENV_PY%" "%APP_DIR%ui.py"
)
if errorlevel 1 (
    set "LAUNCH_ERR=%ERRORLEVEL%"
    echo.
    echo [ERROR] Glass Nova exited with error code %LAUNCH_ERR%.
    echo Check the message above for details.
    echo.
    pause
    exit /b %LAUNCH_ERR%
)
endlocal
exit /b 0

REM ------------------------------------------------------------
REM Helper: Find a compatible Python (3.10 - 3.14; prefers 3.12/3.11)
REM ------------------------------------------------------------
:find_compatible_python
for %%C in ("py -3.12" "py -3.11" "py -3" "python") do (
    call %%~C -c "import sys; raise SystemExit(0 if sys.version_info[0]==3 and sys.version_info[1] in (10,11,12,13,14) else 1)" >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=%%~C"
        for /f "usebackq delims=" %%V in (`%%~C -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2^>nul`) do set "PY_VER=%%V"
        exit /b 0
    )
)
exit /b 1

REM ------------------------------------------------------------
REM Helper: Detect any installed Python version for clearer error message
REM ------------------------------------------------------------
:find_any_python
for %%C in ("py" "python") do (
    call %%~C -c "import sys" >nul 2>&1
    if not errorlevel 1 (
        for /f "usebackq delims=" %%V in (`%%~C -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2^>nul`) do set "ANY_PY_VER=%%V"
        exit /b 0
    )
)
exit /b 1
