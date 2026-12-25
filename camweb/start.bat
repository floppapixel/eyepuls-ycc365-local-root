@echo off
rem camweb - local control panel for EYEPLUS_DEV (192.168.1.125)
cd /d "%~dp0"
start "" http://127.0.0.1:8088
py -3.13 -u server.py
