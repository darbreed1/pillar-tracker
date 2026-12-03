@echo off
cd /d "%~dp0"
echo Run started %date% %time% > poll.log
for %%P in (animals_nature food_kitchen_science human_body_health history_ancient_mysteries space_planet_earth science_tech_engineering) do (
  echo. >> poll.log
  echo ===== %%P ===== >> poll.log
  python tracker.py poll --pillar %%P >> poll.log 2>&1
)
python tracker.py report >> poll.log 2>&1
echo Run finished %date% %time% >> poll.log
