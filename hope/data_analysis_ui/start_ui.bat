@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0..\.."
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -X utf8 -m hope.data_analysis_ui %*
) else (
    python -X utf8 -m hope.data_analysis_ui %*
)
if errorlevel 1 pause
popd
endlocal
