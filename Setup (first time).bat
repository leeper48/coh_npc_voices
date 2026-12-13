@echo off
rem First-time setup on a new PC.  Needs Python 3.12 or newer on the PATH.
rem Makes the Python environment in the venv folder, installs what Sidekick
rem needs, and lets Python find the cnv folder.
cd /d "%~dp0"
python --version || (echo Python was not found. Install Python 3.12 or newer first. & pause & exit /b 1)
if not exist venv\Scripts\python.exe python -m venv venv || (pause & exit /b 1)
venv\Scripts\python.exe -m pip install --upgrade pip
venv\Scripts\python.exe -m pip install -r requirements.txt || (echo Something failed to install. & pause & exit /b 1)
echo %~dp0> venv\Lib\site-packages\cnv_dev.pth
echo.
echo Done. Put your ElevenLabs key in a file called eleven_labs.key in this
echo folder, then start Sidekick with "Sidekick (no console).vbs".
pause
