@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "PLUGIN_ROOT=%%~fI"
if defined SUITE_DATA_DIR goto use_suite_dir
if defined PLUGIN_DATA goto use_plugin_dir
if exist "%USERPROFILE%\.gemini\antigravity\plugin_data" (
    set "DATA_DIR=%USERPROFILE%\.gemini\antigravity\plugin_data\agent-engineering-suite"
) else (
    set "DATA_DIR=%USERPROFILE%\.gemini\plugin-data\agent-engineering-suite"
)
goto fast_venv
:use_suite_dir
set "DATA_DIR=%SUITE_DATA_DIR%"
goto fast_venv
:use_plugin_dir
set "DATA_DIR=%PLUGIN_DATA%"
:fast_venv
if not exist "%DATA_DIR%\.venv\Scripts\python.exe" goto find_python
if not exist "%DATA_DIR%\.venv\.ready_sha256" goto find_python
if not exist "%PLUGIN_ROOT%\requirements.sha256" goto find_python
set "READY_SHA="
for /f "usebackq delims=" %%H in ("%DATA_DIR%\.venv\.ready_sha256") do set "READY_SHA=%%H"
set "REQ_SHA="
for /f "usebackq delims=" %%E in ("%PLUGIN_ROOT%\requirements.sha256") do set "REQ_SHA=%%E"
if not defined READY_SHA goto find_python
if not "%READY_SHA%"=="%REQ_SHA%" goto find_python
"%DATA_DIR%\.venv\Scripts\python.exe" -B "%PLUGIN_ROOT%\src\suite\controllers\suite_cli.py" %*
exit /b %ERRORLEVEL%
:find_python
set "PY_CMD="
for /f "delims=" %%P in ('where py.exe 2^>nul') do if not defined PY_CMD set "PY_CMD=py -3"
if defined PY_CMD goto run_sys
for /f "delims=" %%P in ('dir /b /ad /o-n C:\Python* 2^>nul') do if not defined PY_CMD if exist "C:\%%P\python.exe" set "PY_CMD=C:\%%P\python.exe"
if defined PY_CMD goto run_sys
for /f "delims=" %%P in ('where python.exe 2^>nul') do (
    echo %%P | findstr /i "WindowsApps" >nul
    if errorlevel 1 if not defined PY_CMD set "PY_CMD=%%P"
)
if not defined PY_CMD set "PY_CMD=python3"
:run_sys
if "%PY_CMD%"=="py -3" goto exec_py_launcher
"%PY_CMD%" -B "%PLUGIN_ROOT%\src\suite\controllers\suite_cli.py" %*
exit /b %ERRORLEVEL%
:exec_py_launcher
py -3 -B "%PLUGIN_ROOT%\src\suite\controllers\suite_cli.py" %*
exit /b %ERRORLEVEL%
