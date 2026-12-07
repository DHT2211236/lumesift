@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
rem Use only an already prepared environment. Never call the legacy installer.
if defined SHIGUANG_WINDOWS_PYTHON goto custom_python
if exist "%~dp0..\.venv\Scripts\python.exe" goto project_python
echo [Error] Set SHIGUANG_WINDOWS_PYTHON to an existing Windows x64 python.exe.
echo Example: set "SHIGUANG_WINDOWS_PYTHON=C:\dev env\Scripts\python.exe"
exit /b 1
:project_python
set "SHIGUANG_WINDOWS_PYTHON=%~dp0..\.venv\Scripts\python.exe"
:custom_python
if exist "%SHIGUANG_WINDOWS_PYTHON%" goto launch
echo [Error] SHIGUANG_WINDOWS_PYTHON must be a full path to an existing python.exe.
exit /b 1
:launch
"%SHIGUANG_WINDOWS_PYTHON%" -B "%~dp0desktop.py" %*
set "SHIGUANG_WINDOWS_EXIT=%errorlevel%"
endlocal & exit /b %SHIGUANG_WINDOWS_EXIT%
