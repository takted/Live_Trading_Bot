@echo off
setlocal

:: --- Configuration ---
:: Set the path to your project's virtual environment activation script.
:: This is the default location for a PyCharm 'venv'.
set VENV_ACTIVATE=C:\PyCharmProjects\Live_Trading_Bot\.venv\Scripts\activate.bat

:: Set the full path to the Python script you want to run.
set PYTHON_SCRIPT=C:\PyCharmProjects\Live_Trading_Bot\itrading\scripts\ibkr_order_management.py

:: --- Execution ---
echo Activating virtual environment...
if not exist "%VENV_ACTIVATE%" (
    echo ERROR: Virtual environment not found at %VENV_ACTIVATE%
    echo Please check the path.
    goto :eof
)
call "%VENV_ACTIVATE%"

echo Running Python script...
:: Add any command-line arguments for your script after %PYTHON_SCRIPT%
:: Example: python %PYTHON_SCRIPT% --lookback-days 7 --fin-instrument USD/CAD
python "%PYTHON_SCRIPT%" %*

echo.
echo Script execution finished.
pause

endlocal