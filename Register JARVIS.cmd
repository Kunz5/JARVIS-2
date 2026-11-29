@echo off
rem Double-click this once. It registers JARVIS with Windows for your user account:
rem   - Settings > Apps > Installed apps > JARVIS (with an uninstaller)
rem   - Start menu and Desktop shortcuts
rem   - Win+R "jarvis"
rem It needs to be run by you (not from inside another app) so Windows records it for real.
cd /d "%~dp0"
".venv\Scripts\python.exe" -m jarvis install
echo.
pause
