@echo off
rem Headless HTTP MCP bridge (see HTTP_BRIDGE.md). Keep this window open;
rem approval dialogs for non-read-only tools appear on this desktop.
cd /d %~dp0
if exist .venv\Scripts\python.exe (
    .venv\Scripts\python.exe -m muse_bridge.http_bridge %*
) else (
    py -3 -m muse_bridge.http_bridge %*
)
pause
