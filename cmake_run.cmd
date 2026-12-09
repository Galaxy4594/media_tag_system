@echo off
cmake -B build .
if errorlevel 1 goto :end
cmake --build build --config Release --parallel
:end
pause
