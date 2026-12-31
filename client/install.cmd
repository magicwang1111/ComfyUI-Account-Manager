@echo off
setlocal
cd /d "%~dp0"
python -m pip install --user --upgrade --force-reinstall --no-deps --no-index --no-build-isolation . || exit /b 1
python register.py || exit /b 1
python -m comfy_am.cli --version
