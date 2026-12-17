@echo off
REM Optional ExecuteFileAction launcher (primary recommended method is WebhookAction)
REM Do NOT expand KEVI_EVENT_DATA on the command line; child process inherits it directly.
pythonw "%~dp0kevi_trigger.py" http://127.0.0.1:8765/kevi/eew
