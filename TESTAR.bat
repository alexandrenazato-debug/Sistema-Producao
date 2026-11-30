@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Execute INSTALAR.bat primeiro.
    pause
    exit /b 1
)

echo Testando Python...
".venv\Scripts\python.exe" --version
echo.
echo Inicie o servidor com INICIAR.bat e depois abra:
echo.
echo http://localhost:8088/health
echo http://localhost:8088/api/config
echo.
pause
