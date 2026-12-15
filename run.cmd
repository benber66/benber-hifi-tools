@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Run build.ps1 first.
    pause
    exit /b 1
)
"%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /optimize+ /platform:x64 /out:dsd_encoder.exe dsd_encoder.cs
if errorlevel 1 exit /b 1
set PYTHONPATH=
".venv\Scripts\python.exe" hifi_app.py
