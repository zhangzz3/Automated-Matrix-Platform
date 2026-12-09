@echo off
chcp 65001 >nul 2>&1
setlocal enabledelayedexpansion

:: ============================================
::   数智自动化平台 Package Script
:: ============================================
echo.
echo ============================================
echo   数智自动化平台 Package Script
echo ============================================
echo.

set "AUTO_YES=%SYNAPSE_AUTO_YES%"
set "AUTO_PACKAGE_TYPE=%SYNAPSE_PACKAGE_TYPE%"
set "PF86="
set "PF64="
for %%I in ("%ProgramFiles(x86)%") do set "PF86=%%~sI"
for %%I in ("%ProgramFiles%") do set "PF64=%%~sI"

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..\..") do set "PROJECT_ROOT=%%~fI\"
set "PROJECT_ROOT_ARG=%PROJECT_ROOT%"
if "%PROJECT_ROOT_ARG:~-1%"=="\" set "PROJECT_ROOT_ARG=%PROJECT_ROOT_ARG:~0,-1%"
cd /d "%PROJECT_ROOT%desktop-electron"
set "ELECTRON_DIST=dist-build"

:: ============================================
:: 0. Sanitize release workspace
:: ============================================
echo [0/7] Sanitize release workspace...
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\release\prepare-release.ps1" -ProjectRoot "%PROJECT_ROOT_ARG%"
if errorlevel 1 (
    echo ERROR: release workspace sanitization failed
    pause
    exit /b 1
)
echo OK: release workspace sanitized
echo.

:: ============================================
:: 0.25 Prepare packaged synenv runtime
:: ============================================
echo [0.25/7] Prepare packaged synenv runtime...
echo.
set "RUNTIME_ENV=%PROJECT_ROOT%dist\runtime\synenv"
if not exist "%PROJECT_ROOT%synenv\Scripts\python.exe" (
    python -m venv "%PROJECT_ROOT%synenv"
    if errorlevel 1 (
        echo ERROR: failed to create synenv virtual environment
        pause
        exit /b 1
    )
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\packaging\prepare_runtime.ps1" -ProjectRoot "%PROJECT_ROOT_ARG%"
if errorlevel 1 (
    echo ERROR: failed to prepare isolated packaged runtime
    pause
    exit /b 1
)
echo OK: packaged synenv runtime ready
echo.

:: ============================================
:: 0.5 Prepare local Redis runtime
:: ============================================
echo [0.5/7] Prepare local Redis runtime...
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\packaging\prepare_redis.ps1" -ProjectRoot "%PROJECT_ROOT_ARG%"
if errorlevel 1 (
    echo ERROR: failed to prepare local Redis runtime
    exit /b 1
)
echo OK: local Redis runtime ready
echo.

:: ============================================
:: 1. Check and stop running process
:: ============================================
echo [1/7] Check and stop running process...
echo.
tasklist /FI "IMAGENAME eq 数智自动化平台.exe" 2>NUL | find /I /N "数智自动化平台.exe">NUL
if "%ERRORLEVEL%"=="0" (
    echo WARNING: 数智自动化平台.exe is running
    if /I "%AUTO_YES%"=="1" (
        echo Auto mode: stopping process
    ) else (
        choice /C YN /M "Stop the process to continue"
        if errorlevel 2 (
            echo ERROR: packaging canceled by user
            pause
            exit /b 1
        )
    )
    echo Stopping process...
    taskkill /F /IM 数智自动化平台.exe >nul 2>&1
    timeout /t 2 >nul
    echo OK: process stopped
) else (
    echo OK: no running process found
)
echo.

:: Stop packaged services that may lock dist-build/dist-out files
powershell -Command "Get-Process | Where-Object { $_.Path -and ( $_.Path -like '*\dist-build\win-unpacked\*' -or $_.Path -like '*\dist\win-unpacked\*' -or $_.Path -like '*\dist-out\*\win-unpacked\*' ) } | Stop-Process -Force" >nul 2>&1

:: ============================================
:: 2. Check Supervisor
:: ============================================
echo [2/7] Check Supervisor status...
echo.

set "SUPERVISOR_PATH="
set "SUPERVISOR_FOUND=0"

:: Location 1: Electron resource copied into the installer payload
if exist "%PROJECT_ROOT%desktop-electron\resources\supervisor\supervisor.exe" (
    set "SUPERVISOR_PATH=%PROJECT_ROOT%desktop-electron\resources\supervisor\supervisor.exe"
    set "SUPERVISOR_FOUND=1"
)

:: Location 2: build\supervisor\supervisor.exe
if "%SUPERVISOR_FOUND%"=="0" (
    if exist "%PROJECT_ROOT%build\supervisor\supervisor.exe" (
        set "SUPERVISOR_PATH=%PROJECT_ROOT%build\supervisor\supervisor.exe"
        set "SUPERVISOR_FOUND=1"
    )
)

:: Location 3: dist\supervisor.exe (PyInstaller output)
if "%SUPERVISOR_FOUND%"=="0" (
    if exist "%PROJECT_ROOT%dist\supervisor.exe" (
        set "SUPERVISOR_PATH=%PROJECT_ROOT%dist\supervisor.exe"
        set "SUPERVISOR_FOUND=1"
    )
)

if "%SUPERVISOR_FOUND%"=="0" (
    echo WARNING: Supervisor not found
    echo.
    echo Checked locations:
    echo   - %PROJECT_ROOT%desktop-electron\resources\supervisor\supervisor.exe
    echo   - %PROJECT_ROOT%build\supervisor\supervisor.exe
    echo   - %PROJECT_ROOT%dist\supervisor.exe
    echo.
    if /I "%AUTO_YES%"=="1" (
        echo Auto mode: continue without Supervisor
    ) else (
        choice /C YN /M "Supervisor not built. Continue anyway (not recommended)"
        if errorlevel 2 (
            echo ERROR: packaging canceled by user
            pause
            exit /b 1
        )
    )
    echo WARNING: continuing without Supervisor...
) else (
    echo OK: Supervisor ready
    echo Path: %SUPERVISOR_PATH%

    powershell -NoProfile -Command "$exe=Get-Item -LiteralPath '%SUPERVISOR_PATH%'; $sources=Get-Item -LiteralPath '%PROJECT_ROOT%desktop-electron\resources\supervisor\supervisor.py','%PROJECT_ROOT%desktop-electron\resources\supervisor\api_server.py' -ErrorAction Stop; if(($sources | Measure-Object LastWriteTime -Maximum).Maximum -gt $exe.LastWriteTime){ exit 1 }"
    if errorlevel 1 (
        echo ERROR: Supervisor source is newer than the packaged supervisor.exe
        echo Run: pyinstaller build\supervisor.spec --clean --noconfirm
        exit /b 1
    )

    tasklist /FI "IMAGENAME eq supervisor.exe" 2>NUL | find /I /N "supervisor.exe">NUL
    if "%ERRORLEVEL%"=="0" (
        echo INFO: Supervisor is running
        taskkill /F /IM supervisor.exe >nul 2>&1
        timeout /t 1 >nul
        echo OK: Supervisor stopped
    )
)
echo.

:: ============================================
:: 3. Read and update version info
:: ============================================
echo [3/7] Read version info...
echo.

set "VERSION_FILE=%PROJECT_ROOT%scripts\packaging\build-version.json"
if not exist "%VERSION_FILE%" (
    echo Creating version file...
    echo {"version": "2.2.0", "buildNumber": 2, "lastBuildDate": ""} > "%VERSION_FILE%"
)

for /f "delims=" %%a in ('powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\packaging\read_build_version.ps1" -Path "%VERSION_FILE%" -Field version') do (
    set "CURRENT_VERSION=%%~a"
)
for /f "delims=" %%a in ('powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\packaging\read_build_version.ps1" -Path "%VERSION_FILE%" -Field buildNumber') do (
    set "BUILD_NUM=%%~a"
)

if not defined CURRENT_VERSION (
    echo ERROR: failed to read version from %VERSION_FILE%
    exit /b 1
)
if not defined BUILD_NUM (
    echo ERROR: failed to read build number from %VERSION_FILE%
    exit /b 1
)

echo Current version: %CURRENT_VERSION%
echo Build number: v%BUILD_NUM%
set "FULL_VERSION=%CURRENT_VERSION%.%BUILD_NUM%"
echo Full version: %FULL_VERSION%
echo.

:: ============================================
:: 4. Clean old build output
:: ============================================
echo [4/7] Clean old build output...
echo.

if exist "%ELECTRON_DIST%\win-unpacked" (
    echo Cleaning %ELECTRON_DIST%\win-unpacked...
    rd /s /q "%ELECTRON_DIST%\win-unpacked" 2>nul
    timeout /t 1 >nul
)

if exist "%ELECTRON_DIST%\*.exe" (
    echo Removing old installers...
    del /q "%ELECTRON_DIST%\*.exe" 2>nul
)

echo OK: cleanup complete
echo.

:: ============================================
:: 5. Check icon file
:: ============================================
echo [5/7] Check icon file...
echo.

if not exist "icon.ico" (
    echo WARNING: icon.ico not found
    echo Using default icon
    echo.
) else (
    echo OK: icon.ico ready
    for %%F in ("icon.ico") do (
        echo File: %%~nxF
        echo Size: %%~zF bytes
    )
    echo.
)

:: ============================================
:: 6. Build frontend (Next.js standalone)
:: ============================================
echo [6/7] Building frontend (Next.js standalone)...
echo.

set "FRONTEND_DIR=%PROJECT_ROOT%syn_frontend_react"
if not exist "%FRONTEND_DIR%\package.json" (
    echo ERROR: frontend directory not found: %FRONTEND_DIR%
    pause
    exit /b 1
)

if not exist "%FRONTEND_DIR%\node_modules" (
    echo ERROR: frontend node_modules missing. Run: cd %FRONTEND_DIR% ^&^& npm install
    pause
    exit /b 1
)

pushd "%FRONTEND_DIR%"
call npm run build
if errorlevel 1 (
    echo ERROR: frontend build failed
    popd
    pause
    exit /b 1
)
if not exist ".next\standalone\server.js" (
    echo ERROR: frontend standalone output missing: .next\standalone\server.js
    popd
    pause
    exit /b 1
)
popd

echo OK: frontend build complete
echo.

:: ============================================
:: 7. Packaging
:: ============================================
echo [7/7] Packaging
echo.

:: ============================================
:: Stage 1: build win-unpacked directory
:: ============================================
echo.
echo Start packaging...
echo ============================================
echo.
echo Building win-unpacked directory...
echo This may take 5-10 minutes. Please wait...
echo.

setlocal DisableDelayedExpansion
set "EB_CLI=%CD%\node_modules\electron-builder\cli.js"
if exist "%EB_CLI%" (
    powershell -NoProfile -Command "Set-Location -LiteralPath '%CD%'; node '%EB_CLI%' --win --x64 --dir --config.extraMetadata.version=%CURRENT_VERSION% --config.buildVersion=%FULL_VERSION%"
) else (
    powershell -NoProfile -Command "Set-Location -LiteralPath '%CD%'; npm run build:dir -- --config.extraMetadata.version=%CURRENT_VERSION% --config.buildVersion=%FULL_VERSION%"
)
set "BUILD_DIR_RC=%ERRORLEVEL%"
endlocal & set "BUILD_DIR_RC=%BUILD_DIR_RC%"

if not "%BUILD_DIR_RC%"=="0" (
    echo.
    echo ERROR: packaging failed
    echo Check the error output above
    pause
    exit /b 1
)

set "UNPACKED_RES=%ELECTRON_DIST%\win-unpacked\resources"
if exist "%UNPACKED_RES%" (
    if not exist "%UNPACKED_RES%\synenv\_python\python.exe" (
        if exist "%RUNTIME_ENV%\_python\python.exe" (
            echo Copying isolated runtime into win-unpacked resources...
            xcopy /E /I /Y "%RUNTIME_ENV%" "%UNPACKED_RES%\synenv\" >nul
        ) else (
            echo ERROR: isolated runtime missing: %RUNTIME_ENV%
            pause
            exit /b 1
        )
    )
    if not exist "%UNPACKED_RES%\browsers" (
        if exist "%PROJECT_ROOT%browsers" (
            echo Copying browsers into win-unpacked resources...
            xcopy /E /I /Y "%PROJECT_ROOT%browsers" "%UNPACKED_RES%\browsers\" >nul
        ) else (
            echo WARNING: browsers source missing: %PROJECT_ROOT%browsers
        )
    )
    if exist "%UNPACKED_RES%\services" (
        echo Removing duplicate PyInstaller service runtimes...
        rd /s /q "%UNPACKED_RES%\services" 2>nul
    )

    if exist "%PROJECT_ROOT%syn_backend" (
        echo Updating syn_backend in win-unpacked resources...
        if exist "%UNPACKED_RES%\syn_backend" (
            echo   - Removing old syn_backend...
            rd /s /q "%UNPACKED_RES%\syn_backend" 2>nul
        )
        echo   - Copying latest syn_backend ^(excluding user data^)...
        robocopy "%PROJECT_ROOT%syn_backend" "%UNPACKED_RES%\syn_backend" /E /NFL /NDL /NJH /NJS /XD "__pycache__" ".pytest_cache" "tests" "logs" "backups" "browser_profiles" "videoFile" "%PROJECT_ROOT%syn_backend\cookiesFile" "%PROJECT_ROOT%syn_backend\cookies" "fingerprints" "debug_screenshots" "uploads" "xray_adapters" "chrome-profile" "%PROJECT_ROOT%syn_backend\data" "chrome-cookie-sniffer" /XF ".env*" "*.pyc" "*.pyo" "test_*" "*.db" "*.db-*" "*.sqlite" "*.sqlite-*" "frontend_accounts_snapshot.json" "account_warmup.json" "cookies.json" "dump.rdb" "appendonly.aof" "appendonly.*" "hermes_agent.toml" "ip_pool.json" >nul
        if errorlevel 8 (
            echo ERROR: failed to copy syn_backend
            pause
            exit /b 1
        )
        echo   OK: syn_backend updated successfully
    ) else (
        echo WARNING: syn_backend source missing: %PROJECT_ROOT%syn_backend
    )

    ) else (
        echo WARNING: %UNPACKED_RES% not found; skip resource sync.
    )

    if exist "%UNPACKED_RES%" (
        echo Sanitizing packaged copy to remove local runtime data...
        powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\packaging\sanitize-package-data.ps1" -PackageRoot "%ELECTRON_DIST%\win-unpacked"
        if errorlevel 1 (
            echo ERROR: packaged data sanitization failed
            pause
            exit /b 1
        )

        if not exist "%UNPACKED_RES%\synenv\_python\python.exe" (
            echo ERROR: win-unpacked missing synenv base python home: %UNPACKED_RES%\synenv\_python\python.exe
            pause
        exit /b 1
    )

    powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\packaging\audit-release.ps1" -PackageRoot "%ELECTRON_DIST%\win-unpacked" -ProjectRoot "%PROJECT_ROOT_ARG%"
    if errorlevel 1 (
        echo ERROR: win-unpacked release audit failed
        pause
        exit /b 1
    )
)

:: ============================================
:: Move to versioned output directory
:: ============================================
echo.
echo Organizing output...

:: Wait for file handles to be released
timeout /t 2 /nobreak >nul

if not exist "dist-out" mkdir "dist-out"
set "OUTPUT_DIR=dist-out\v%BUILD_NUM%"
if not exist "%OUTPUT_DIR%" mkdir "%OUTPUT_DIR%"

if exist "%ELECTRON_DIST%\win-unpacked" (
    echo Moving win-unpacked to %OUTPUT_DIR%...

    :: Remove old output if exists
    if exist "%OUTPUT_DIR%\win-unpacked" (
        echo Removing old output...
        rd /s /q "%OUTPUT_DIR%\win-unpacked" 2>nul
        timeout /t 1 /nobreak >nul
        if exist "%OUTPUT_DIR%\win-unpacked" (
            echo ERROR: old output is still locked: %OUTPUT_DIR%\win-unpacked
            echo Stop the packaged application and retry the build.
            pause
            exit /b 1
        )
    )

    :: Try to move first (faster)
    move "%ELECTRON_DIST%\win-unpacked" "%OUTPUT_DIR%\win-unpacked" >nul 2>&1
    if errorlevel 1 (
        echo WARNING: move failed, using robocopy instead...
        robocopy "%ELECTRON_DIST%\win-unpacked" "%OUTPUT_DIR%\win-unpacked" /E /MOVE /NFL /NDL /NJH /NJS /R:3 /W:2 >nul
        if errorlevel 8 (
            echo ERROR: robocopy failed
            pause
            exit /b 1
        )
    )
    echo OK: win-unpacked moved
    if not exist "%OUTPUT_DIR%\win-unpacked\数智自动化平台.exe" (
        echo ERROR: invalid output structure; packaged executable not found at:
        echo   %OUTPUT_DIR%\win-unpacked\数智自动化平台.exe
        pause
        exit /b 1
    )
)

echo.
echo ============================================
echo OK: stage 1 complete
echo ============================================
echo.
echo Output directory: %OUTPUT_DIR%\win-unpacked
echo.
echo Please test:
echo   1. Run: %OUTPUT_DIR%\win-unpacked\数智自动化平台.exe
echo   2. Check Supervisor starts
echo   3. Check backend service status
echo   4. Check frontend access
echo.
echo ============================================
echo.

:: ============================================
:: Select packaging type
:: ============================================
echo.
echo Choose packaging type:
echo   [1] NSIS installer
echo   [2] Inno Setup installer
echo   [3] Directory only
if defined AUTO_PACKAGE_TYPE (
    set "PACKAGE_TYPE=%AUTO_PACKAGE_TYPE%"
) else if /I "%AUTO_YES%"=="1" (
    set "PACKAGE_TYPE=2"
) else (
    set /p "PACKAGE_TYPE=Choose ^(1/2/3, default=2^): "
    if "!PACKAGE_TYPE!"=="" set "PACKAGE_TYPE=2"
)
set "PACKAGE_TYPE=!PACKAGE_TYPE: =!"
if "!PACKAGE_TYPE!"=="" set "PACKAGE_TYPE=2"

if "!PACKAGE_TYPE!"=="3" goto :DONE

if "!PACKAGE_TYPE!"=="1" goto :BUILD_NSIS_INSTALLER

if "!PACKAGE_TYPE!"=="2" (
    echo.
    echo ============================================
    echo Stage 2: build installer ^(Inno Setup^)
    echo ============================================
    echo.

    cd /d "%PROJECT_ROOT%desktop-electron"
    set "APP_VERSION=%CURRENT_VERSION%"
    set "APP_BUILD_NUM=%BUILD_NUM%"
    set "SOURCE_DIR=!CD!\!OUTPUT_DIR!\win-unpacked"
    set "OUTPUT_DIR=!CD!\!OUTPUT_DIR!"
    set "OUTPUT_DIR_INNO=!OUTPUT_DIR!"
    set "ICON_FILE=!CD!\icon.ico"

    if not exist "!SOURCE_DIR!" (
        echo ERROR: Source directory not found: !SOURCE_DIR!
        pause
        exit /b 1
    )

    if not exist "!SOURCE_DIR!\resources\syn_backend" (
        if exist "!PROJECT_ROOT!syn_backend" (
            echo INFO: syn_backend missing in output; copying...
            robocopy "!PROJECT_ROOT!syn_backend" "!SOURCE_DIR!\resources\syn_backend" /E /NFL /NDL /NJH /NJS /XD "__pycache__" ".pytest_cache" "tests" "logs" "backups" "browser_profiles" "videoFile" "!PROJECT_ROOT!syn_backend\cookiesFile" "!PROJECT_ROOT!syn_backend\cookies" "fingerprints" "debug_screenshots" "uploads" "xray_adapters" "chrome-profile" "!PROJECT_ROOT!syn_backend\data" "chrome-cookie-sniffer" /XF ".env*" "*.pyc" "*.pyo" "test_*" "*.db" "*.db-*" "*.sqlite" "*.sqlite-*" "frontend_accounts_snapshot.json" "account_warmup.json" "cookies.json" "dump.rdb" "appendonly.aof" "appendonly.*" "hermes_agent.toml" "ip_pool.json" >nul
            if errorlevel 8 (
                echo ERROR: failed to copy syn_backend
                pause
                exit /b 1
            )
        ) else (
            echo WARNING: syn_backend source missing: !PROJECT_ROOT!syn_backend
        )
    )

    set "INNO_ISCC=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
    set "INNO_COMPIL32=C:\Program Files (x86)\Inno Setup 6\Compil32.exe"
    if exist "!INNO_ISCC!" (
        "!INNO_ISCC!" installer.iss
    ) else if exist "!INNO_COMPIL32!" (
        "!INNO_COMPIL32!" /cc installer.iss
    ) else (
        echo WARNING: Inno Setup not found, falling back to NSIS installer...
        goto :BUILD_NSIS_INSTALLER
    )
    if errorlevel 1 (
        echo ERROR: Inno Setup compilation failed
        pause
        exit /b 1
    )
    goto :DONE
)

:BUILD_NSIS_INSTALLER
echo.
echo ============================================
echo Stage 2: build installer ^(NSIS^)
echo ============================================
echo.
set "EB_CLI=%CD%\node_modules\electron-builder\cli.js"
if exist "!EB_CLI!" (
    powershell -NoProfile -Command "Set-Location -LiteralPath '%CD%'; node '!EB_CLI!' --win --x64 --config.extraMetadata.version=%CURRENT_VERSION% --config.buildVersion=%FULL_VERSION%"
) else (
    powershell -NoProfile -Command "Set-Location -LiteralPath '%CD%'; npm run build -- --config.extraMetadata.version=%CURRENT_VERSION% --config.buildVersion=%FULL_VERSION%"
)
if errorlevel 1 (
    echo ERROR: npm run build failed
    pause
    exit /b 1
)
if exist "%ELECTRON_DIST%\*.exe" (
    move "%ELECTRON_DIST%\*.exe" "%OUTPUT_DIR%\" >nul
    if errorlevel 1 (
        echo ERROR: failed to move NSIS installer
        pause
        exit /b 1
    )
) else (
    echo ERROR: NSIS installer not found in %ELECTRON_DIST%
    pause
    exit /b 1
)
goto :DONE

echo ERROR: invalid packaging type: !PACKAGE_TYPE!
pause
exit /b 1

:DONE
set "FINAL_INSTALLER="
for %%F in ("%OUTPUT_DIR%\*.exe") do set "FINAL_INSTALLER=%%~fF"
powershell -NoProfile -ExecutionPolicy Bypass -File "%PROJECT_ROOT%scripts\packaging\audit-release.ps1" -PackageRoot "%OUTPUT_DIR%\win-unpacked" -InstallerPath "%FINAL_INSTALLER%" -ProjectRoot "%PROJECT_ROOT_ARG%"
if errorlevel 1 (
    echo ERROR: final release audit failed
    pause
    exit /b 1
)
if defined FINAL_INSTALLER (
    if exist "%OUTPUT_DIR%\win-unpacked" (
        echo Removing audited unpacked directory from delivery output...
        rd /s /q "%OUTPUT_DIR%\win-unpacked" 2>nul
        if exist "%OUTPUT_DIR%\win-unpacked" (
            echo ERROR: failed to remove unpacked delivery directory
            pause
            exit /b 1
        )
        echo OK: delivery output contains installer only
    )
)
echo.
echo ============================================
echo OK: packaging complete
echo ============================================
echo Output directory: %OUTPUT_DIR%
echo.
if /I "%AUTO_YES%"=="1" goto :EOF
pause
goto :EOF
