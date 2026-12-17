@echo off
cd /d "%~dp0"
python "%~dp0bridge_server.py" --config "%~dp0config.json"
