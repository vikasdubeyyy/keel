@echo off
rem Short launcher: `.\keel` = `python main.py` from any folder. All arguments are passed on.
python "%~dp0main.py" %*
