@echo off
rem ============================================================
rem  ZhiWen stop-all launcher (Windows)
rem  Stops backend(8000) / OCR Worker(8090) / frontend(5173) / OpenSearch(9200) /
rem  SearXNG(optional Docker container) and orphaned MCP child processes.
rem  MySQL service is left as-is.
rem  Args are passed to scripts\stop_all.ps1 (e.g. -KeepMCP).
rem ============================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop_all.ps1" %*
echo.
pause
