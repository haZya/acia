@echo off
setlocal
set "ROOT=%~dp0..\.."
pushd "%ROOT%" >nul
if defined PYTHONPATH (
  set "PYTHONPATH=%ROOT%\apps\cli\src;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%ROOT%\apps\cli\src"
)
if exist "%ROOT%\.venv\Scripts\python.exe" (
  "%ROOT%\.venv\Scripts\python.exe" -m corp_intel %*
) else (
  uv run python -m corp_intel %*
)
set "RC=%ERRORLEVEL%"
popd >nul
exit /b %RC%
