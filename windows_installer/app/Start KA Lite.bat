@echo off
setlocal
title KA Lite Server
cd /d "%~dp0"

if "%KA_LITE_PORT%"=="" set "KA_LITE_PORT=8008"

echo ============================================================
echo   KA Lite - offline learning server
echo.
echo   URL:    http://127.0.0.1:%KA_LITE_PORT%/
echo   Data:   %USERPROFILE%\.kalite
echo.
echo   Keep this window open while KA Lite is in use.
echo   Press Ctrl+C or close this window to stop the server.
echo.
echo   The first start may take a few minutes while the local
echo   database is initialized. Later starts are much faster.
echo ============================================================
echo.

rem Seed the bundled English curriculum database on first launch (or after
rem an interrupted install that left a 0-byte database).
"%~dp0python\python.exe" "%~dp0seed_content.py"

rem Open the browser once the server is accepting connections.
start "" /b "%~dp0python\pythonw.exe" "%~dp0open_browser.py"

"%~dp0python\python.exe" -m kalite start --foreground --port=%KA_LITE_PORT%

echo.
echo KA Lite has stopped.
pause
