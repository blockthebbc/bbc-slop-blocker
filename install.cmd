@echo off
setlocal
set "SOURCE=%~dp0."
set PY=py -3
%PY% -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && goto ready
set PY="%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist %PY% goto ready
echo Python is missing. Installing it now.
winget install --exact --id Python.Python.3.13 --scope user
if exist %PY% goto ready
echo Python did not install. Get it from https://www.python.org/downloads/ and open this file again.
pause
exit /b 1
:ready
%PY% -m pip install --upgrade "%SOURCE%"
if errorlevel 1 goto failed
cd /d "%USERPROFILE%"
%PY% -m bbc_slop_blocker %*
if errorlevel 1 goto failed
exit /b 0
:failed
pause
exit /b 1
