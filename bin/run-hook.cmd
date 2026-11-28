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
goto find_python
:use_suite_dir
set "DATA_DIR=%SUITE_DATA_DIR%"
goto find_python
:use_plugin_dir
set "DATA_DIR=%PLUGIN_DATA%"
:find_python
set "PY_CMD="
for /f "delims=" %%P in ('where py.exe 2^>nul') do if not defined PY_CMD set "PY_CMD=py -3"
if defined PY_CMD goto check_venv
for /f "delims=" %%P in ('dir /b /ad /o-n C:\Python* 2^>nul') do if not defined PY_CMD if exist "C:\%%P\python.exe" set "PY_CMD=C:\%%P\python.exe"
if defined PY_CMD goto check_venv
for /f "delims=" %%P in ('where python.exe 2^>nul') do (
    echo %%P | findstr /i "WindowsApps" >nul
    if errorlevel 1 if not defined PY_CMD set "PY_CMD=%%P"
)
if not defined PY_CMD set "PY_CMD=python3"
:check_venv
if not exist "%DATA_DIR%\.venv\Scripts\python.exe" goto run_sys
if not exist "%DATA_DIR%\.venv\.ready_sha256" goto run_sys
set "READY_SHA="
for /f "usebackq delims=" %%H in ("%DATA_DIR%\.venv\.ready_sha256") do set "READY_SHA=%%H"
if not defined READY_SHA goto run_sys
set "REQ_SHA="
if "%PY_CMD%"=="py -3" goto hash_with_py
for /f "usebackq delims=" %%E in (`call "%PY_CMD%" -B "%PLUGIN_ROOT%\src\suite\adapters\plugin_data_paths.py" 2^>nul`) do set "REQ_SHA=%%E"
goto compare_hash
:hash_with_py
for /f "usebackq delims=" %%E in (`py -3 -B "%PLUGIN_ROOT%\src\suite\adapters\plugin_data_paths.py" 2^>nul`) do set "REQ_SHA=%%E"
:compare_hash
if not defined REQ_SHA goto run_sys
if not "%READY_SHA%"=="%REQ_SHA%" goto run_sys
"%DATA_DIR%\.venv\Scripts\python.exe" -B "%PLUGIN_ROOT%\src\suite\controllers\hook_dispatcher.py" %*
exit /b %ERRORLEVEL%
:run_sys
if "%PY_CMD%"=="py -3" goto exec_py_launcher
"%PY_CMD%" -B "%PLUGIN_ROOT%\src\suite\controllers\hook_dispatcher.py" %*
exit /b %ERRORLEVEL%
:exec_py_launcher
py -3 -B "%PLUGIN_ROOT%\src\suite\controllers\hook_dispatcher.py" %*
exit /b %ERRORLEVEL%
