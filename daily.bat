@echo off
cd /d "%~dp0"
python tracker.py poll --watchlist
python tracker.py report
