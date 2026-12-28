@echo off
REM ==========================================================================
REM  fetch_nse_now.bat - v17.23.1
REM  Double-click on any WEEKDAY to refresh the NSE pledge / promoter data.
REM  About once a week is enough: the pipeline uses the data for 14 days.
REM  Takes about 5 minutes. If a GitHub sign-in window opens, sign in there.
REM  Avoid Sundays: NSE sends an empty pledge list.
REM
REM  Exit codes: 0 = on GitHub, 1 = not uploaded, 2 = NSE returned nothing,
REM  3 = NSE returned one list empty, previous data kept.
REM  Everything below is one block on purpose: Windows reads it in one go, so
REM  the "git pull" inside the fetch can safely update this file while it runs.
REM ==========================================================================
setlocal EnableDelayedExpansion
cd /d "%~dp0"
(
    echo.
    echo  NSE pledge / promoter data - %date% %time%
    echo  Please keep this window open until it says DONE or NOT DONE.
    echo  ----------------------------------------------------------
    python fetch_nse_local.py --push --interactive
    set "RC=!ERRORLEVEL!"
    echo.
    if "!RC!"=="0" (
        echo  DONE - the data is on GitHub. The next daily run will use it.
    ) else if "!RC!"=="2" (
        echo  NOT DONE - NSE returned nothing. The previous data is kept.
        echo  Turn off any VPN and try again in a few minutes.
    ) else if "!RC!"=="3" (
        echo  NOT DONE - NSE sent an empty list. The previous data is kept.
        echo  Try again later, on a weekday.
    ) else if "!RC!"=="9009" (
        echo  NOT DONE - Python was not found on this computer.
    ) else (
        echo  NOT DONE - the data is not on GitHub. The reason is shown above.
        echo  Take a screenshot of this window before closing it.
    )
    echo.
    pause
    exit /b !RC!
)
