@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Missing project environment. See README.md.
    pause
    popd
    exit /b 1
)
".venv\Scripts\python.exe" -m opendisk
set "result=%errorlevel%"
if not "%result%"=="0" pause
popd
exit /b %result%
