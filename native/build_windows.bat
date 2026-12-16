@echo off
chcp 65001 >nul
rem Сборка C++-парсера логов для Windows. Результат: native\dflog.dll
rem Нужен один из компиляторов:
rem   - Visual Studio (Build Tools): запускать из "x64 Native Tools Command Prompt";
rem   - MinGW-w64 (g++ в PATH).
rem Разрядность DLL должна совпадать с разрядностью Python (обычно x64).
cd /d "%~dp0"
where cl >nul 2>nul
if %errorlevel%==0 (
    cl /nologo /O2 /EHsc /std:c++17 /LD dflog.cpp /Fe:dflog.dll
    del /q dflog.obj dflog.exp dflog.lib 2>nul
    goto done
)
where g++ >nul 2>nul
if %errorlevel%==0 (
    g++ -O2 -std=c++17 -shared -static -o dflog.dll dflog.cpp
    goto done
)
echo Не найден компилятор C++ (cl или g++). Приложение будет работать через pymavlink (медленнее).
exit /b 1
:done
echo Собрано: %~dp0dflog.dll
