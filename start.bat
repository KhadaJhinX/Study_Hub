@echo off
rem ============================================================
rem  Study Hub - local launcher (silent / background)
rem
rem  Starts the server with pythonw.exe (no console window) and
rem  opens http://127.0.0.1:8765 in your browser, then this
rem  window closes immediately.
rem
rem  To stop it:  Task Manager -> pythonw.exe -> End task
rem  Log file:    data\study_hub.log  (only needed for debugging)
rem  Data file:   data\study_hub.db
rem ============================================================
cd /d "%~dp0"
start "" pythonw run.py --open
exit
