@echo off
cd /d "%~dp0"
python tracker.py poll
python tracker.py report
