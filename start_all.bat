@echo off
rem ============================================================
rem  ZhiWen one-click launcher (Windows)
rem  Double-click to check/start: MySQL / OpenSearch /
rem  backend(8000) / frontend(5173) / OCR Worker(8090),
rem  then open the browser. Already-running parts are skipped.
rem  SearXNG(optional) is NOT started unless -WithSearch is given
rem  (it may launch Docker Desktop and create/start a searxng container).
rem  Args are passed to scripts\start_all.ps1 (e.g. -NoBrowser -WithSearch).
rem  Closing this window does NOT stop backend/OpenSearch.
rem  Stop everything with: start_all.bat -Stop   (or stop_all.bat)
rem ============================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_all.ps1" %*
echo.
pause
