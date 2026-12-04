@echo off
rem One-command tasks from cmd.exe: run.bat check ^| eval ^| release vX.Y.Z
rem Logic is in scripts\tasks.py; this only picks the Python to run it with.
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0scripts\tasks.py" %*
exit /b %ERRORLEVEL%
