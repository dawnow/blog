@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0new-post.ps1" %*
if errorlevel 1 (
  echo.
  pause
  exit /b 1
)
endlocal
